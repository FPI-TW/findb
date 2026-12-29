import {
  expect,
  test,
  type APIRequestContext,
  type Page,
} from "@playwright/test"

const backend = "http://127.0.0.1:18081"

async function state(request: APIRequestContext) {
  return (await request.get(`${backend}/fixture/state`)).json()
}

async function login(page: Page, role = "owner") {
  await page.goto("/dashboard/login")
  await page.waitForLoadState("networkidle")
  await page.getByLabel("帳號", { exact: true }).fill(role)
  await page.getByLabel("密碼", { exact: true }).fill("fixture-password")
  await page.getByRole("button", { name: "登入", exact: true }).click()
  await expect(page.getByRole("heading", { name: "營運概況" })).toBeVisible()
  await expect(
    page.getByRole("heading", { name: "市場與資料來源" })
  ).toBeVisible()
  await expect(page.getByRole("button", { name: "全部停止" })).toHaveCount(0)
  await page
    .getByRole("navigation", { name: "營運資料分類" })
    .getByRole("link", { name: "排程控制" })
    .click()
  await expect(
    page.getByRole("button", { name: /展開 full_market_finlab_v1/ })
  ).toBeVisible()
}

test.beforeEach(async ({ request }) => {
  await request.post(`${backend}/fixture/reset`, { data: {} })
})

test("normal login and retired profile deep links show one schedule section without mutations", async ({
  page,
  request,
}) => {
  await page.goto("/dashboard/operations/?profile=pilot")
  await expect(page).toHaveURL(/\/login/)
  await login(page)
  const navigation = page.getByRole("navigation", { name: "營運資料分類" })
  const overviewLink = navigation.getByRole("link", { name: "排程控制" })
  const deliveriesLink = navigation.getByRole("link", { name: "缺漏告警" })
  await expect(overviewLink).toHaveAttribute("aria-current", "page")
  await expect(page.getByRole("tab", { name: /Pilot/ })).toHaveCount(0)
  await expect(page.getByText(/Pilot/)).toHaveCount(0)
  await expect(page.getByText("pilot_finlab_v1")).toHaveCount(0)
  await expect(page.getByRole("region", { name: "資料抓取排程" })).toBeVisible()
  const finlab = page.getByRole("article", { name: "full_market_finlab_v1" })
  await expect(finlab).toContainText("等待下一輪")
  await expect(finlab.getByText("技術詳細資料")).toBeHidden()
  await finlab.getByRole("button", { name: /展開/ }).click()
  await page
    .getByRole("button", { name: /展開 full_market_twelve_data_v1/ })
    .click()
  await page.getByRole("button", { name: "重新整理" }).click()
  await expect(finlab.getByRole("button", { name: /收合/ })).toHaveAttribute(
    "aria-expanded",
    "true"
  )
  await expect(
    page.getByRole("region", { name: "full_market_finlab_v1 Owner 設定" })
  ).toContainText("已啟用")
  await expect(
    page.getByRole("region", { name: "full_market_finlab_v1 Runtime 實況" })
  ).toContainText("執行中：等待下一輪")
  await expect(
    page.getByRole("region", {
      name: "full_market_twelve_data_v1 Runtime 實況",
    })
  ).toContainText("已停止")
  await expect(
    page.getByText("1 已啟用 · 0 抓取中（共 3 個排程）")
  ).toBeVisible()
  await expect(page.getByText("尚不可部署：1 個排程還沒停好")).toBeVisible()
  // Secondary fields stay in each card's collapsed detail block.
  await expect(page.getByText("環境：production").first()).toBeHidden()
  await finlab.getByText("技術詳細資料").click()
  await expect(page.getByText("環境：production").first()).toBeVisible()
  const admitted = page.getByRole("list", { name: "本次凍結範圍" })
  await expect(admitted.getByText("台股日K")).toBeVisible()
  await expect(
    admitted.getByRole("button", { name: "複製資料集代碼 tw_equity_eod" })
  ).toBeVisible()
  const feeds = page
    .getByRole("list", { name: "Feed 就緒狀態" })
    .getByRole("listitem")
  await expect(feeds.filter({ hasText: "tw_equity_eod" })).toContainText(
    "Ready · 首次日期 2026-10-06"
  )
  const etf = feeds.filter({ hasText: "tw_etf_eod" })
  await expect(etf).toContainText("baseline_missing · 首次日期 尚未啟動")
  await page.evaluate(() => {
    let copied = ""
    Object.defineProperty(navigator, "clipboard", {
      value: {
        writeText: async (text: string) => {
          copied = text
        },
        readText: async () => copied,
      },
    })
  })
  await etf.getByRole("button", { name: "複製資料集代碼 tw_etf_eod" }).click()
  await expect(page.getByText("已複製資料集代碼")).toBeVisible()
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(
    "tw_etf_eod"
  )
  await page.getByText("尚不可部署：1 個排程還沒停好").click()
  await expect(
    page.getByText(
      "部署前人工確認：請停止所有排程，確認每個排程的「Owner 設定」與「Runtime 實況」均為已停止。"
    )
  ).toBeVisible()
  await page.goto("/dashboard/operations/?profile=full_market")
  await expect(page.getByRole("heading", { name: "營運概況" })).toBeVisible()
  await overviewLink.click()
  await expect(page.getByRole("region", { name: "資料抓取排程" })).toBeVisible()
  await expect(page.getByText("pilot_finlab_v1")).toHaveCount(0)
  await page.reload()
  await expect(page.getByRole("region", { name: "資料抓取排程" })).toBeVisible()
  await deliveriesLink.click()
  await expect(deliveriesLink).toHaveAttribute("aria-current", "page")
  await expect(overviewLink).not.toHaveAttribute("aria-current", "page")
  await page.goBack()
  await expect(overviewLink).toHaveAttribute("aria-current", "page")
  await page.goForward()
  await expect(deliveriesLink).toHaveAttribute("aria-current", "page")
  expect((await state(request)).mutations).toEqual([])
})

test("cancel and Escape are side-effect free; batch start skips blocked and running controls", async ({
  page,
  request,
}) => {
  await login(page)
  await page
    .getByRole("button", {
      name: "twelve_data full_market_twelve_data_v1 設為已啟用",
    })
    .click()
  await expect(page.getByRole("alertdialog")).toContainText(
    "full_market_twelve_data_v1"
  )
  await page.getByRole("button", { name: "取消", exact: true }).click()
  expect((await state(request)).mutations).toEqual([])
  await page.getByText(/全部啟動將跳過/).click()
  await expect(
    page.getByText("full_market_taifex_v1（缺少已發布的官方 baseline）")
  ).toBeVisible()
  await page.getByRole("button", { name: "全部啟動", exact: true }).click()
  await expect(page.getByRole("alertdialog")).not.toContainText("Pilot")
  await page.keyboard.press("Escape")
  await expect(page.getByRole("alertdialog")).toHaveCount(0)
  expect((await state(request)).mutations).toEqual([])
  await page.getByRole("button", { name: "全部啟動", exact: true }).click()
  await page.getByRole("button", { name: "確認全部啟動", exact: true }).click()
  await expect(
    page.getByRole("button", {
      name: "twelve_data full_market_twelve_data_v1 設為已停止",
    })
  ).toBeVisible()
  await page.getByRole("button", { name: "全部停止", exact: true }).click()
  await page.getByRole("button", { name: "確認全部停止", exact: true }).click()
  // Bulk updates are sequential; wait for every card before reading mutations.
  for (const name of [
    "finlab full_market_finlab_v1 設為已啟用",
    "twelve_data full_market_twelve_data_v1 設為已啟用",
  ])
    await expect(page.getByRole("button", { name })).toBeEnabled()
  await expect
    .poll(async () => (await state(request)).mutations)
    .toEqual([
      {
        scheduler_key: "full_market_twelve_data_v1",
        desired_state: "running",
        expected_revision: 1,
      },
      {
        scheduler_key: "full_market_finlab_v1",
        desired_state: "stopped",
        expected_revision: 1,
      },
      {
        scheduler_key: "full_market_twelve_data_v1",
        desired_state: "stopped",
        expected_revision: 2,
      },
    ])
})

test("all blocked starts and non-Owner sessions cannot mutate controls", async ({
  page,
  request,
}) => {
  await request.post(`${backend}/fixture/reset`, { data: { allBlocked: true } })
  await login(page)
  await expect(
    page.getByRole("button", { name: "全部啟動", exact: true })
  ).toBeDisabled()
  await expect(page.getByText(/全部啟動將跳過/)).toContainText(
    "跳過 3 個 Scheduler"
  )
  expect((await state(request)).mutations).toEqual([])
  await page.context().clearCookies()
  await request.post(`${backend}/fixture/reset`, { data: { role: "operator" } })
  await login(page, "operator")
  await expect(
    page.getByRole("button", { name: "全部啟動", exact: true })
  ).toHaveCount(0)
  await expect(
    page.getByRole("button", { name: "全部停止", exact: true })
  ).toHaveCount(0)
  expect((await state(request)).mutations).toEqual([])
})

test("partial refresh failure and recovery preserve controls and scheduler row positions", async ({
  page,
  request,
}) => {
  await page.setViewportSize({ width: 1440, height: 1000 })
  await login(page)
  const controls = page.getByRole("button", {
    name: "全部啟動",
    exact: true,
  })
  const card = page.getByRole("button", {
    name: "twelve_data full_market_twelve_data_v1 設為已啟用",
  })
  const queue = page.getByRole("heading", {
    name: "資料抓取排程",
    exact: true,
  })
  const targets = [controls, card, queue]
  const original = await Promise.all(
    targets.map(target => target.boundingBox())
  )
  await request.post(`${backend}/fixture/overview-config`, {
    data: { failurePath: "/api/v1/admin/schedulers" },
  })
  await page.getByRole("button", { name: "重新整理", exact: true }).click()
  await expect(page.getByRole("alert")).toContainText("保留最後成功資料")
  await expect(controls).toBeEnabled()
  for (const [index, target] of targets.entries())
    expect(
      Math.abs((await target.boundingBox())!.y - original[index]!.y)
    ).toBeLessThanOrEqual(1)
  await request.post(`${backend}/fixture/overview-config`, { data: {} })
  await page.getByRole("button", { name: "重試", exact: true }).click()
  await expect(page.getByRole("alert")).toHaveCount(0)
  for (const [index, target] of targets.entries())
    expect(
      Math.abs((await target.boundingBox())!.y - original[index]!.y)
    ).toBeLessThanOrEqual(1)
  expect((await state(request)).mutations).toEqual([])
})
