import { expect, test, type Locator, type Page } from "@playwright/test"

async function expectKeyboardFocus(control: Locator) {
  await expect(control).toBeFocused()
  await expect(control).toHaveCSS("outline-style", "none")
  await expect(control).toHaveCSS("box-shadow", /inset/)
}

async function fits(page: Page) {
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth - window.innerWidth
    )
  ).toBeLessThanOrEqual(0)
}
const mobile = { width: 390, height: 844 }
const desktop = { width: 1440, height: 900 }
test("scheduler density, direct links and mobile monitoring", async ({
  page,
  request,
}) => {
  await request.post("http://127.0.0.1:18081/fixture/reset", {
    data: { fullCatalog: true },
  })
  await page.setViewportSize(desktop)
  await page.goto("/dashboard/login")
  await page.waitForLoadState("networkidle")
  await page.getByLabel("帳號", { exact: true }).fill("owner")
  await page.getByLabel("密碼", { exact: true }).fill("fixture-password")
  await page.getByRole("button", { name: "登入", exact: true }).click()
  await expect(page.getByText("查看缺口", { exact: false })).toBeVisible()
  await page.getByRole("link", { name: /查看排程/ }).click()
  await expect(
    page.getByRole("button", { name: /收合 full_market_twelve_data_v1/ })
  ).toBeVisible()
  await page
    .getByRole("button", { name: /收合 full_market_twelve_data_v1/ })
    .click()
  const rows = page.getByRole("article")
  await expect(rows).toHaveCount(8)
  await expect(rows.first()).toBeInViewport({ ratio: 1 })
  await expect(rows.last()).toBeInViewport({ ratio: 1 })
  const collapse = page.getByRole("button", { name: "收合側欄" })
  const overview = page.getByRole("link", { name: "營運概況", exact: true })
  await collapse.press("Tab")
  await expectKeyboardFocus(overview)
  await page.keyboard.press("Shift+Tab")
  await expectKeyboardFocus(collapse)
  await collapse.click()
  await expect(
    page.getByRole("link", { name: "缺漏告警", exact: true })
  ).toBeVisible()
  const expand = page.getByRole("button", { name: "展開側欄" })
  await expand.press("Tab")
  await expectKeyboardFocus(overview)
  await expand.click()
  const schedulers = page.getByRole("link", { name: "排程控制", exact: true })
  await schedulers.click()
  await expect(schedulers).toHaveAttribute("aria-current", "page")
  await expect(schedulers).toHaveCSS("outline-style", "none")
  await expect(schedulers).toHaveCSS("box-shadow", "none")
  await fits(page)
  await page.setViewportSize(mobile)
  await page.emulateMedia({ colorScheme: "dark", reducedMotion: "reduce" })
  await fits(page)
  await expect(page.locator("html")).toHaveClass(/dark/)
  await page.getByRole("link", { name: "概況", exact: true }).click()
  await expect(page.getByRole("heading", { name: "營運概況" })).toBeVisible()
  await fits(page)
  await page.getByRole("link", { name: "缺漏告警", exact: true }).click()
  const alerts = page.getByRole("table", { name: "未解決的交付缺漏" })
  await expect(
    alerts.getByText("台股日K", { exact: true }).first()
  ).toBeVisible()
  await expect(
    alerts.getByText("tw_equity_eod", { exact: true }).first()
  ).toBeVisible()
  await fits(page)
  await page.getByRole("button", { name: "選單", exact: true }).click()
  await page.getByRole("button", { name: "關閉選單" }).press("Tab")
  await expectKeyboardFocus(overview)
  await page.emulateMedia({ forcedColors: "active" })
  await expect(overview).toHaveCSS("outline-style", "solid")
  await expect(overview).toHaveCSS("outline-offset", "-2px")
  await page.emulateMedia({ forcedColors: "none" })
  await page.getByRole("dialog").getByRole("link", { name: "排程控制" }).click()
  await expect(rows).toHaveCount(8)
  await fits(page)
})

test("Lookup keeps its default dataset view and mobile instrument drawer", async ({
  page,
}) => {
  const keys = [
    "tw_equity_eod",
    "tw_etf_eod",
    "tw_futures_eod",
    "hk_equity_eod",
    "hk_index_eod",
    "us_equity_eod",
    "us_index_eod",
    "tw_equity_bar_1m",
  ]
  await page.route("**/api/v1/serve/datasets", route =>
    route.fulfill({
      json: {
        data: keys.map(key => ({
          market: key.slice(0, 2).toUpperCase(),
          dataset_key: key,
          interval: "1d",
          availability: "available",
          operation_id: "list_eod",
          coverage: {
            coverage_start_date: "2019-01-02",
            coverage_end_date: "2026-11-23",
            instrument_count: 1052,
          },
        })),
      },
    })
  )
  await page.route("**/api/v1/serve/instruments?*", route =>
    route.fulfill({
      json: {
        success: true,
        data: [
          {
            instrument_id: "test-id",
            market: "TW",
            symbol: "2330",
            name: "台積電",
            asset_class: "equity",
            currency: "TWD",
            status: "active",
            coverage: {
              eod: {
                first_date: "2026-01-01",
                latest_date: "2026-09-01",
                latest_close: 1050,
              },
            },
          },
        ],
        facets: {
          markets: ["TW"],
          asset_classes: ["equity"],
          statuses: ["active"],
        },
        pagination: {
          total_pages: 1,
          total_records: 1,
          page: 1,
          page_size: 50,
        },
      },
    })
  )
  await page.setViewportSize(desktop)
  await page.goto("/dashboard/lookup")
  await expect(page.getByText("共 8 個資料集")).toBeVisible()
  await fits(page)
  await page.setViewportSize(mobile)
  await expect(page.getByText("2019-01-02").first()).toBeInViewport()
  await expect(page.getByText("2026-11-23").first()).toBeInViewport()
  await fits(page)
  await page.getByRole("tab", { name: "標的", exact: true }).click()
  const detail = page.getByRole("button", { name: "查看 2330 詳情" })
  await expect(detail).toBeVisible()
  await fits(page)
  await detail.click()
  await expect(page.getByRole("dialog")).toBeVisible()
  await fits(page)
  await expect(page.getByRole("dialog")).toBeFocused()
  const example = page.getByRole("button", { name: /日 K list_eod/ })
  await expect(example).toHaveAttribute("aria-expanded", "false")
  await example.click()
  await expect(
    page.getByText("GET /api/v1/serve/eod?instruments=TW:2330")
  ).toBeVisible()
  await page.keyboard.press("Escape")
  await expect(detail).toBeFocused()
})
