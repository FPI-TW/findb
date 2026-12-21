import { expect, test } from "@playwright/test"

const backend = "http://127.0.0.1:18081"

test("raw audit searches local names and keys, submits only the selected code and accepts unknown keys", async ({
  page,
  request,
}) => {
  await request.post(`${backend}/fixture/reset`, { data: {} })
  const state = async () =>
    (await request.get(`${backend}/fixture/state`)).json()
  await page.goto("/dashboard/login")
  await page.waitForLoadState("networkidle")
  await page.getByLabel("帳號", { exact: true }).fill("owner")
  await page.getByLabel("密碼", { exact: true }).fill("fixture-password")
  await page.getByRole("button", { name: "登入", exact: true }).click()
  await page.getByRole("link", { name: "原始資料", exact: true }).click()
  const submit = page.getByRole("button", { name: "查詢", exact: true })
  await expect(submit).toBeEnabled()
  const trigger = page.locator("#dataset-key")
  const search = page.getByRole("combobox", { name: "搜尋資料集名稱或代碼" })
  const count = (await state()).reads["/api/v1/admin/raw-payloads"]
  await page.getByLabel("起始日期").fill("2026-10-01")
  await trigger.click()
  await expect(search).toBeFocused()
  await search.fill("美股日K")
  await expect(page.getByRole("option")).toHaveCount(2)
  await expect(
    page.getByRole("option", { name: /Twelve Data 補缺/ })
  ).toBeVisible()
  await page
    .getByRole("option", { name: "美股日K（FMP） us_equity_fmp_eod" })
    .click()
  await expect(trigger).toHaveText("美股日K（FMP）")
  await expect(page.getByLabel("起始日期")).toHaveValue("2026-10-01")
  expect((await state()).reads["/api/v1/admin/raw-payloads"]).toBe(count)
  await submit.click()
  await expect
    .poll(async () => (await state()).rawAudit)
    .toMatchObject({
      dataset_key: "us_equity_fmp_eod",
      date_from: "2026-10-01",
      page: "1",
      include_payload: "false",
    })
  await expect(page).toHaveURL(/dataset=us_equity_fmp_eod/)
  // Hold the client module so even fast runners exercise the server-rendered trigger.
  const modulePath = "**/src/features/operations/RawDatasetFilter.tsx*"
  let resume!: () => void
  const gate = new Promise<void>(resolve => {
    resume = resolve
  })
  await page.route(
    modulePath,
    async route => {
      await gate
      await route.continue()
    },
    { times: 1 }
  )
  try {
    await Promise.all([
      page.waitForRequest(modulePath),
      page.reload({ waitUntil: "commit" }),
    ])
    await expect(trigger).toHaveText("美股日K（FMP）")
    await expect(trigger).toBeDisabled()
  } finally {
    resume()
  }
  await expect(trigger).toBeEnabled()
  await trigger.click()
  await expect(search).toBeFocused()
  await search.fill("TW_EQUITY_MINUTE")
  await expect(page.getByRole("option", { name: /已退役/ })).toBeVisible()
  await search.press("Escape")
  await expect(trigger).toHaveText("美股日K（FMP）")
  await trigger.click()
  await search.fill("US_EQUITY")
  await search.press("Enter")
  await expect(trigger).toHaveText("美股日K（Twelve Data 補缺）")
  await trigger.click()
  await search.fill("US_EQUITY")
  await search.press("ArrowDown")
  await search.press("Enter")
  await expect(trigger).toHaveText("美股日K（FMP）")
  await trigger.click()
  await search.fill(" legacy_custom_v2 ")
  await search.press("Enter")
  await expect(trigger).toHaveText("legacy_custom_v2")
  await submit.click()
  await expect
    .poll(async () => (await state()).rawAudit.dataset_key)
    .toBe("legacy_custom_v2")
  await expect(page).toHaveURL(/dataset=legacy_custom_v2/)
  await page.setViewportSize({ width: 375, height: 700 })
  await trigger.click()
  await expect(
    page.getByRole("option", { name: "legacy_custom_v2", selected: true })
  ).toBeVisible()
  await expect(page.getByRole("listbox")).toBeInViewport()
  await page.getByRole("option", { name: "全部資料集" }).click()
  await submit.click()
  await expect
    .poll(async () => (await state()).rawAudit.dataset_key)
    .toBeUndefined()
  await expect(trigger).toHaveText("全部資料集")
  expect((await state()).mutations).toEqual([])
})
